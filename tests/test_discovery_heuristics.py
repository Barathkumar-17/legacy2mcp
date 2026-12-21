import pytest

from legacy2mcp.discovery.heuristics import WRITE_VERB_PREFIXES, looks_like_write

# State-changing operations in Salesforce's Partner WSDL that used to match no
# prefix and so stayed exposed with allow_write_operations: false (#241).
SALESFORCE_WRITES = [
    "sendEmail",
    "resetPassword",
    "merge",
    "upsert",
    "undelete",
    "emptyRecycleBin",
    "invalidateSessions",
    "process",
    "convertLead",
]


@pytest.mark.parametrize("name", SALESFORCE_WRITES)
def test_salesforce_state_changing_operations_look_like_writes(name):
    assert looks_like_write(name)


@pytest.mark.parametrize("name", [n.upper() for n in SALESFORCE_WRITES])
def test_write_check_ignores_case(name):
    assert looks_like_write(name)


@pytest.mark.parametrize("name", ["getUserInfo", "query", "queryMore", "search", "describeSObjects", "retrieve", "getServerTimestamp", "ListRecords"])
def test_read_operations_are_still_reads(name):
    assert not looks_like_write(name)


def test_new_prefixes_are_in_the_shared_list():
    for prefix in ("send", "reset", "merge", "upsert", "undelete", "empty", "invalidate", "process", "convert"):
        assert prefix in WRITE_VERB_PREFIXES


@pytest.mark.parametrize(
    "name", ["ConvertTemperature", "convertCurrency", "processStatus", "mergeRequests", "senders"]
)
def test_read_only_names_that_start_with_a_write_verb_are_treated_as_writes(name):
    # A bare prefix cannot tell `convertLead` from `ConvertTemperature`, so both
    # are treated as writes. That is the fail-closed direction; a per-operation
    # override is tracked in #241.
    assert looks_like_write(name)


def test_include_operations_does_not_override_the_write_check():
    from legacy2mcp.adapters.soap_adapter import SoapAdapter
    from legacy2mcp.config import SoapAdapterSettings

    read_only = SoapAdapter(
        "sf", SoapAdapterSettings(wsdl_url="partner.wsdl", include_operations=["ConvertTemperature"])
    )
    assert read_only._operation_is_enabled("ConvertTemperature") is False

    write_enabled = SoapAdapter(
        "sf",
        SoapAdapterSettings(
            wsdl_url="partner.wsdl",
            include_operations=["ConvertTemperature"],
            allow_write_operations=True,
        ),
    )
    assert write_enabled._operation_is_enabled("ConvertTemperature") is True
