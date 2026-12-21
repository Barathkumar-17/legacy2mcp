"""Offline tests for the SOAP service_address endpoint override."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
import requests
from pydantic import ValidationError
from zeep.wsdl.bindings.soap import SoapBinding

from legacy2mcp.adapters import soap_adapter
from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.soap_adapter import SoapAdapter
from legacy2mcp.config import SoapAdapterSettings
from tests.mock_soap_service import WSDL, create_app

PORT = 8204
ENDPOINT = f"http://127.0.0.1:{PORT}/calculator"
WSDL_URL = f"{ENDPOINT}?wsdl"
DEAD_ENDPOINT = "http://127.0.0.1:9/calculator"


@pytest.fixture(scope="module", autouse=True)
def mock_soap_service():
    app = create_app(DEAD_ENDPOINT)
    thread = threading.Thread(
        target=lambda: app.run(host="127.0.0.1", port=PORT, use_reloader=False),
        daemon=True,
    )
    thread.start()
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            requests.get(WSDL_URL, timeout=0.2)
            break
        except requests.RequestException:
            time.sleep(0.1)
    yield


def test_service_address_override_is_what_gets_called():
    adapter = SoapAdapter(
        "calc",
        SoapAdapterSettings(wsdl_url=WSDL_URL, service_address=ENDPOINT),
    )
    tools = adapter.discover_tools()
    add_tool = next(tool for tool in tools if tool.name == "calc_Add")
    assert add_tool.metadata["service_address"] == ENDPOINT

    import asyncio

    assert asyncio.run(adapter.invoke("calc_Add", {"intA": 5, "intB": 6})) == {
        "AddResult": 11
    }
    adapter.close()


def test_inspect_metadata_keeps_the_wsdl_address_without_an_override():
    adapter = SoapAdapter("calc", SoapAdapterSettings(wsdl_url=WSDL_URL))
    add_tool = next(tool for tool in adapter.discover_tools() if tool.name == "calc_Add")
    assert add_tool.metadata["service_address"] == DEAD_ENDPOINT
    adapter.close()


def test_service_address_override_works_for_imported_wsdl_bindings(tmp_path):
    namespace = "http://legacy2mcp.example/calculator"
    body = WSDL.split('<wsdl:service name="Calculator">')[0]
    inner = body.split("<wsdl:definitions", 1)[1].split(">", 1)[1]
    inner = inner.rsplit("</wsdl:definitions>", 1)[0]
    defs = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<wsdl:definitions xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/"\n'
        '                  xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/"\n'
        f'                  xmlns:tns="{namespace}"\n'
        '                  xmlns:xsd="http://www.w3.org/2001/XMLSchema"\n'
        f'                  targetNamespace="{namespace}">\n{inner}\n</wsdl:definitions>\n'
    )
    main = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<wsdl:definitions xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/"\n'
        '                  xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/"\n'
        f'                  xmlns:tns="{namespace}"\n'
        f'                  xmlns:defs="{namespace}"\n'
        f'                  targetNamespace="{namespace}">\n'
        f'  <wsdl:import namespace="{namespace}" location="defs.wsdl"/>\n'
        '  <wsdl:service name="Calculator">\n'
        '    <wsdl:port name="CalculatorSoap" binding="defs:CalculatorSoap">\n'
        f'      <soap:address location="{DEAD_ENDPOINT}"/>\n'
        "    </wsdl:port>\n"
        "  </wsdl:service>\n"
        "</wsdl:definitions>\n"
    )
    (tmp_path / "defs.wsdl").write_text(defs, encoding="utf-8")
    main_path = tmp_path / "main.wsdl"
    main_path.write_text(main, encoding="utf-8")

    adapter = SoapAdapter(
        "calc",
        SoapAdapterSettings(wsdl_url=str(main_path), service_address=ENDPOINT),
    )
    tools = adapter.discover_tools()
    assert any(tool.name == "calc_Add" for tool in tools)

    import asyncio

    assert asyncio.run(adapter.invoke("calc_Add", {"intA": 2, "intB": 3})) == {
        "AddResult": 5
    }
    adapter.close()


def test_wsse_invocation_prefers_the_service_address_override(monkeypatch):
    monkeypatch.setenv("SOAP_WSSE_PASSWORD", "message-secret")
    settings = SoapAdapterSettings.model_validate(
        {
            "wsdl_url": "https://service.example.test/calculator?wsdl",
            "service_address": "https://service.example.test/calculator",
            "wsse": {
                "username_token": {
                    "username": "message-reader",
                    "password_env": "SOAP_WSSE_PASSWORD",
                    "digest": False,
                }
            },
        }
    )
    adapter = SoapAdapter("secure", settings)
    calls = []

    class OverrideProxy:
        def GetRecord(self, **kwargs):
            calls.append(kwargs)
            return {"value": kwargs["value"]}

    class Client:
        service = None

        def bind(self, service_name, port_name):
            raise AssertionError("the WSDL port should not be used when service_address is set")

    adapter._client = Client()  # noqa: SLF001
    adapter._service_overrides[("ExactService", "ExactSoapPort")] = OverrideProxy()  # noqa: SLF001
    adapter._tool_index["secure_GetRecord"] = (  # noqa: SLF001
        "ExactService",
        "ExactSoapPort",
        "GetRecord",
        None,
    )
    import asyncio

    assert asyncio.run(adapter.invoke("secure_GetRecord", {"value": 7})) == {"value": 7}
    assert calls == [{"value": 7}]


def test_password_text_rejects_an_http_service_address_override(monkeypatch):
    monkeypatch.setenv("SOAP_WSSE_PASSWORD", "message-secret")
    binding = SoapBinding(
        None,
        "{http://legacy2mcp.example/calculator}CalculatorSoap",
        None,
        "http://schemas.xmlsoap.org/soap/http",
        "document",
    )
    binding._operations = {"GetRecord": SimpleNamespace()}  # noqa: SLF001
    port = SimpleNamespace(
        binding=binding,
        binding_options={"address": "https://service.example.test/calculator"},
    )
    service = SimpleNamespace(ports={"CalculatorSoap": port})
    client = SimpleNamespace(wsdl=SimpleNamespace(services={"Calculator": service}))
    monkeypatch.setattr(soap_adapter.zeep, "Client", lambda *args, **kwargs: client)
    settings = SoapAdapterSettings.model_validate(
        {
            "wsdl_url": "https://service.example.test/calculator?wsdl",
            "service_address": "http://service.example.test/calculator",
            "wsse": {
                "username_token": {
                    "username": "message-reader",
                    "password_env": "SOAP_WSSE_PASSWORD",
                    "digest": False,
                }
            },
        }
    )

    with pytest.raises(AdapterError, match="HTTPS service addresses"):
        SoapAdapter("secure", settings)._get_client()


@pytest.mark.parametrize("value", ["", "   ", "https://service.example.test/a b"])
def test_service_address_rejects_blank_or_whitespace(value):
    with pytest.raises(ValidationError, match="service_address"):
        SoapAdapterSettings(wsdl_url="https://service.example.test/calc?wsdl", service_address=value)
