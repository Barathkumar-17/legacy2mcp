from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers import perl
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.walk import LANGUAGE_BY_EXT, SourceFile

pytestmark = pytest.mark.skipif(
    not perl.available(), reason="tree-sitter-perl optional dependency is not installed"
)


def analyze(tmp_path: Path, rel: str, text: str):
    source = SourceFile(path=tmp_path / Path(rel).name, rel=rel, language="perl")
    return perl.PerlAnalyzer().analyze(source, text)


def routes(tmp_path: Path, rel: str, text: str):
    result = analyze(tmp_path, rel, text)
    return {(e.method, e.path): e.handler for e in result.entry_points}


def effects(result):
    return [(e.kind, e.op, e.detail, e.verb) for f in result.module.functions for e in f.side_effects]


def test_perl_extensions_are_walked():
    assert LANGUAGE_BY_EXT[".pl"] == LANGUAGE_BY_EXT[".pm"] == LANGUAGE_BY_EXT[".cgi"] == "perl"


def test_availability_is_boolean():
    assert isinstance(perl.available(), bool)


def test_mojolicious_lite_routes_and_params(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app.pl",
        """use Mojolicious::Lite -signatures;

get '/orders/:id' => sub ($c) {
    my $id = $c->param('id');
    $c->render(json => { id => $id });
};

post '/orders' => sub ($c) {
    $c->render(status => 201);
};

app->start;
""",
    )
    found = {(e.method, e.path): e for e in result.entry_points}
    assert set(found) == {("GET", "/orders/{id}"), ("POST", "/orders")}
    assert all(e.framework == "mojolicious" for e in result.entry_points)
    assert found[("GET", "/orders/{id}")].handler.endswith("::<GET /orders/{id}>")
    assert "mojolicious" in result.frameworks


def test_mojolicious_route_table_with_under_bridge(tmp_path: Path):
    found = routes(
        tmp_path,
        "lib/Shop.pm",
        """package Shop;
use Mojo::Base 'Mojolicious';

sub startup {
    my $self = shift;
    my $r    = $self->routes;

    $r->get('/health')->to('health#check');
    $r->route('/ping')->via('GET')->to('health#ping');

    my $admin = $r->under('/admin')->to('auth#check');
    $admin->get('/orders')->to('orders#index');
    $admin->post('/orders/:id/refund')->to('orders#refund');
}

1;
""",
    )
    assert found[("GET", "/health")] == "Shop::Controller::Health.check"
    assert found[("GET", "/ping")] == "Shop::Controller::Health.ping"
    assert found[("GET", "/admin/orders")] == "Shop::Controller::Orders.index"
    assert found[("POST", "/admin/orders/{id}/refund")] == "Shop::Controller::Orders.refund"


def test_under_bridge_prefix_and_auth_check_are_inherited(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Shop.pm",
        """package Shop;
use Mojo::Base 'Mojolicious';

sub startup {
    my $self = shift;
    my $r    = $self->routes;
    my $admin = $r->under('/admin')->to('auth#check');
    $admin->get('/orders')->to('orders#index');
    $r->get('/public')->to('health#check');
}

1;
""",
    )
    by_path = {e.path: e for e in result.entry_points}
    assert by_path["/admin/orders"].middleware == ["auth#check"]
    assert by_path["/public"].middleware == []


def test_a_bridge_that_is_not_an_auth_check_is_not_middleware(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Shop.pm",
        """package Shop;
use Mojo::Base 'Mojolicious';

sub startup {
    my $self = shift;
    my $r    = $self->routes;
    my $api  = $r->under('/api')->to('format#negotiate');
    $api->get('/orders')->to('orders#index');
}

1;
""",
    )
    assert result.entry_points[0].path == "/api/orders"
    assert result.entry_points[0].middleware == []


def test_a_route_table_that_arrives_as_a_parameter_is_still_read(tmp_path: Path):
    found = routes(
        tmp_path,
        "lib/Shop.pm",
        """package Shop;
use Mojo::Base 'Mojolicious';

sub startup {
    my ($self, $r) = @_;
    $r->get('/takes-r')->to('main#index');
}

1;
""",
    )
    assert found[("GET", "/takes-r")] == "Shop::Controller::Main.index"


def test_an_http_client_call_is_not_a_route_table(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Shop/Sync.pm",
        """package Shop::Sync;
use LWP::UserAgent;

sub pull {
    my $class = shift;
    my $ua = LWP::UserAgent->new;
    $ua->get('https://api.example.com/orders');
}

1;
""",
    )
    assert result.entry_points == []
    assert ("http_out", "read", "https://api.example.com/orders", "get") in effects(result)


def test_cgi_form_reading_inside_a_sub_is_still_a_post(tmp_path: Path):
    result = analyze(
        tmp_path,
        "cgi-bin/dispatch.cgi",
        """#!/usr/bin/perl
use CGI;
my $q = CGI->new;

sub handler {
    my ($q) = @_;
    my $id = $q->param('id');
    return "order $id";
}

print $q->header('text/plain');
print handler($q);
""",
    )
    assert result.entry_points[0].method == "POST"


def test_a_bridge_to_a_non_check_is_not_authentication(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Shop.pm",
        """package Shop;
use Mojo::Base 'Mojolicious';

sub startup {
    my $self = shift;
    my $r    = $self->routes;
    my $reports = $r->under('/reports')->to('admin#dashboard');
    $reports->get('/sales')->to('reports#sales');
}

1;
""",
    )
    route = result.entry_points[0]
    assert route.path == "/reports/sales"
    assert route.middleware == []


def test_catalyst_action_alone_is_not_a_route(tmp_path: Path):
    found = routes(
        tmp_path,
        "lib/Shop/Controller/Legacy.pm",
        """package Shop::Controller::Legacy;
use Moose;
BEGIN { extends 'Catalyst::Controller'; }

sub end : Action { }
sub purge : Action : Args(0) { }
sub view : Local('show') : Args(1) { }

1;
""",
    )
    # `:Action` gives an action no URL: `end` is a hook, and a private helper
    # is reachable only through `$c->forward`.
    assert found == {("ANY", "/legacy/show/{capture1}"): "Shop::Controller::Legacy.view"}


def test_catalyst_forward_reaches_a_private_action(tmp_path: Path):
    root = tmp_path / "shop"
    (root / "lib" / "Shop" / "Controller").mkdir(parents=True)
    (root / "lib" / "Shop" / "Controller" / "Orders.pm").write_text(
        """package Shop::Controller::Orders;
use Moose;
BEGIN { extends 'Catalyst::Controller'; }

sub audit : Action : Args(0) {
    my ($self, $c) = @_;
    $c->model('DB::Audit')->create({ event => 'purge' });
}

sub purge : Local : Args(0) {
    my ($self, $c) = @_;
    $c->forward('audit');
}

1;
"""
    )
    analysis = run_analysis(root)
    assert [e.path for e in analysis.entry_points] == ["/orders/purge"]
    flow = analysis.flows[0]
    assert flow.risk == "low_risk_write"
    assert any(step.kind == "call" and step.function.endswith("Orders.audit") for step in flow.steps)


def test_a_bridge_to_author_list_is_not_authentication(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Blog.pm",
        """package Blog;
use Mojo::Base 'Mojolicious';

sub startup {
    my $self = shift;
    my $r    = $self->routes;
    my $blog = $r->under('/blog')->to('authors#author_list');
    $blog->get('/posts')->to('posts#index');
    my $admin = $r->under('/admin')->to('auth#check_session');
    $admin->get('/posts')->to('posts#index');
}

1;
""",
    )
    by_path = {e.path: e.middleware for e in result.entry_points}
    assert by_path["/blog/posts"] == []
    assert by_path["/admin/posts"] == ["auth#check_session"]


def test_chained_capture_args_are_named_from_the_signature(tmp_path: Path):
    root = tmp_path / "shop"
    (root / "lib" / "Shop" / "Controller").mkdir(parents=True)
    (root / "lib" / "Shop" / "Controller" / "Catalog.pm").write_text(
        """package Shop::Controller::Catalog;
use Moose;
BEGIN { extends 'Catalyst::Controller'; }

sub item : Chained('/') : PathPart('catalog') : CaptureArgs(1) {
    my ($self, $c, $sku) = @_;
}

sub detail : Chained('item') : PathPart('detail') : Args(0) {
    my ($self, $c) = @_;
}

1;
"""
    )
    analysis = run_analysis(root)
    route = next(e for e in analysis.entry_points if e.path == "/catalog/{sku}/detail")
    # the capture is one path input, not a path placeholder plus a body param
    assert [(p.name, p.location) for p in route.params] == [("sku", "path")]


def test_two_argument_sendmail_pipe_is_email(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Shop/Mail.pm",
        """package Shop::Mail;

sub send {
    my $class = shift;
    open(my $mh, '|sendmail -t') or die $!;
    print $mh "To: customer@example.com\n\nhello\n";
    close $mh;
}

1;
""",
    )
    assert effects(result) == [("email", "write", "sendmail -t", "open")]


def test_a_file_that_raises_does_not_leak_handlers(tmp_path: Path, monkeypatch):
    analyzer = perl.PerlAnalyzer()
    original = analyzer._entry_points
    seen = {"n": 0}

    def boom(*args, **kwargs):
        if seen["n"] == 0:
            seen["n"] += 1
            raise RuntimeError("boom")
        return original(*args, **kwargs)

    monkeypatch.setattr(analyzer, "_entry_points", boom)
    with pytest.raises(RuntimeError):
        analyzer.analyze(
            SourceFile(path=tmp_path / "a.pl", rel="a.pl", language="perl"),
            "use Mojolicious::Lite;\nget '/x' => sub { 1 };\napp->start;\n",
        )
    second = analyzer.analyze(
        SourceFile(path=tmp_path / "b.pm", rel="b.pm", language="perl"),
        "package Shop;\nsub plain { }\n1;\n",
    )
    assert [f.qualname for f in second.module.functions] == ["Shop.plain"]


def test_dancer2_routes_and_prefix(tmp_path: Path):
    found = routes(
        tmp_path,
        "app.pl",
        """use Dancer2;

get '/status' => sub { return 'ok' };

prefix '/api';

get '/orders/:id' => sub {
    my $id = route_parameters->get('id');
    return $id;
};

post '/orders' => sub {
    my $note = body_parameters->get('note');
};

prefix '/admin' => sub {
    get '/users' => sub { return 'users' };
};

dance;
""",
    )
    assert found[("GET", "/status")] == "app.pl::<GET /status>"
    assert found[("GET", "/api/orders/{id}")] == "app.pl::<GET /api/orders/{id}>"
    assert found[("POST", "/api/orders")] == "app.pl::<POST /api/orders>"
    # a prefix block nests inside the prefix already in force
    assert found[("GET", "/api/admin/users")] == "app.pl::<GET /api/admin/users>"


def test_dancer2_parameter_locations(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app.pl",
        """use Dancer2;

get '/orders/:id' => sub {
    my $id   = route_parameters->get('id');
    my $page = query_parameters->get('page');
    return $id;
};

post '/orders' => sub {
    my $note = body_parameters->get('note');
};

dance;
""",
    )
    params = {p.name: p.location for f in result.module.functions for p in f.params}
    assert params["id"] == "path"
    assert params["page"] == "query"
    assert params["note"] == "form"


def test_catalyst_path_local_and_global(tmp_path: Path):
    found = routes(
        tmp_path,
        "lib/Shop/Controller/Orders.pm",
        """package Shop::Controller::Orders;
use Moose;
BEGIN { extends 'Catalyst::Controller'; }

sub index : Path : Args(0) { }
sub view : Path('show') : Args(1) { }
sub local : Local : Args(0) { }
sub health : Global : Args(0) { }
sub internal : Private { }

1;
""",
    )
    # `:Path` with no argument uses the action name as the path part
    assert found[("ANY", "/orders/index")] == "Shop::Controller::Orders.index"
    assert found[("ANY", "/orders/show/{capture1}")] == "Shop::Controller::Orders.view"
    assert found[("ANY", "/orders/local")] == "Shop::Controller::Orders.local"
    assert found[("ANY", "/health")] == "Shop::Controller::Orders.health"
    assert len(found) == 4  # :Private is not a route


def test_catalyst_chained_paths_and_capture_names(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Shop/Controller/Catalog.pm",
        """package Shop::Controller::Catalog;
use Moose;
BEGIN { extends 'Catalyst::Controller'; }

sub base : Chained('/') : PathPart('catalog') : CaptureArgs(0) { }

sub item : Chained('base') : PathPart('item') : Args(1) {
    my ($self, $c, $sku) = @_;
}

sub deep : Chained('item') : PathPart('') : Args(0) { }

1;
""",
    )
    found = {e.path: e for e in result.entry_points}
    assert "/catalog/item/{sku}" in found
    assert "/catalog/item/{sku}" in found and found["/catalog/item/{sku}"].handler.endswith(".item")


def test_catalyst_auth_in_a_chained_ancestor_is_middleware(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Shop/Controller/Admin.pm",
        """package Shop::Controller::Admin;
use Moose;
BEGIN { extends 'Catalyst::Controller'; }

sub authz : Chained('/') : PathPart('') : CaptureArgs(0) {
    my ($self, $c) = @_;
    $c->authenticate({ username => $c->req->params->{user} });
}

sub reports : Chained('authz') : PathPart('reports') : Args(0) { }

1;
""",
    )
    assert [e.path for e in result.entry_points] == ["/reports"]
    assert result.entry_points[0].middleware == ["authenticate"]


def test_cgi_script_is_one_route_at_its_own_path(tmp_path: Path):
    result = analyze(
        tmp_path,
        "cgi-bin/orders.cgi",
        """#!/usr/bin/perl
use CGI;
my $q = CGI->new;
my $id = $q->param('id');
print $q->header('text/plain');
print "order $id\\n";
""",
    )
    assert [(e.kind, e.framework, e.method, e.path) for e in result.entry_points] == [
        ("http_route", "cgi", "POST", "/cgi-bin/orders"),
    ]
    assert result.entry_points[0].handler == "cgi-bin/orders.cgi::<main>"
    assert [(p.name, p.location) for p in result.entry_points[0].params] == [("id", "form")]


def test_cgi_script_without_form_data_is_a_get(tmp_path: Path):
    result = analyze(
        tmp_path,
        "bin/report.cgi",
        """#!/usr/bin/perl
use CGI qw(:standard);
my $q = CGI->new;
my $day = $q->url_param('day');
print $q->header('text/csv');
""",
    )
    assert result.entry_points[0].method == "GET"
    assert [(p.name, p.location) for p in result.entry_points[0].params] == [("day", "query")]


def test_a_plain_module_is_not_a_route(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Shop/Orders.pm",
        """package Shop::Orders;
sub refund { my ($class, $id) = @_; return $id }
1;
""",
    )
    assert result.entry_points == []
    assert result.module.name == "Shop::Orders"
    assert result.module.exports["refund"] == "Shop::Orders.refund"


def test_dbi_effects_take_the_table_and_verb_from_the_sql(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Shop/Orders.pm",
        """package Shop::Orders;
use DBI;

sub refund {
    my ($class, $id) = @_;
    my $dbh = DBI->connect("dbi:Pg:dbname=shop");
    $dbh->do("UPDATE orders SET status = 'refunded' WHERE id = ?", undef, $id);
    my $sth = $dbh->prepare("SELECT * FROM order_lines WHERE order_id = ?");
    $sth->execute($id);
}

sub purge {
    my $class = shift;
    my $dbh = DBI->connect("dbi:Pg:dbname=shop");
    $dbh->do("DELETE FROM carts");
}

1;
""",
    )
    found = effects(result)
    assert ("db", "write", "orders", "UPDATE") in found
    assert ("db", "read", "order_lines", "SELECT") in found
    assert ("db", "write", "carts", "DELETE") in found


def test_sql_in_a_heredoc_is_read(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Shop/Orders.pm",
        """package Shop::Orders;
use DBI;

sub purge {
    my ($class, $id) = @_;
    my $dbh = DBI->connect("dbi:Pg:dbname=shop");
    my $sql = <<"SQL";
DELETE FROM audit_log WHERE order_id = ?
SQL
    $dbh->do($sql, undef, $id);
}

1;
""",
    )
    assert ("db", "write", "audit_log", "DELETE") in effects(result)


def test_dbix_class_effects_name_the_result_class(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Shop/Controller/Orders.pm",
        """package Shop::Controller::Orders;
sub update : Local {
    my ($self, $c, $id) = @_;
    $c->model('DB::Order')->find($id)->update({ status => 'paid' });
    $c->model('DB::Order')->create({ id => 1 });
    $c->model('DB::Order')->search({ status => 'open' });
}

1;
""",
    )
    found = effects(result)
    assert ("db", "write", "DB::Order", "update") in found
    assert ("db", "write", "DB::Order", "create") in found
    assert ("db", "read", "DB::Order", "search") in found


def test_http_mail_file_and_auth_effects(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Shop/Notify.pm",
        """package Shop::Notify;
use LWP::UserAgent;
use HTTP::Tiny;
use Net::SMTP;
use Email::Sender::Simple qw(sendmail);

sub send_receipt {
    my ($class, $email) = @_;
    my $ua = LWP::UserAgent->new;
    $ua->post('https://hooks.example.com/receipt', ['id' => 1]);
    my $http = HTTP::Tiny->new;
    $http->get('https://api.example.com/status');
    my $smtp = Net::SMTP->new('mail.example.com');
    $smtp->mail('shop@example.com');
    $smtp->to('customer@example.com');
    $smtp->data;
    sendmail($email);
    open(my $fh, '>', "/var/log/receipts.log") or die $!;
    print $fh "sent\\n";
    close $fh;
    open(my $in, '<', "/etc/shop.conf") or die $!;
    unlink("/tmp/stale.lock");
}

1;
""",
    )
    found = effects(result)
    assert ("http_out", "write", "https://hooks.example.com/receipt", "post") in found
    assert ("http_out", "read", "https://api.example.com/status", "get") in found
    assert ("email", "write", "Net::SMTP", "mail") in found
    assert ("email", "write", "", "sendmail") in found
    assert ("file", "write", "/var/log/receipts.log", "open") in found
    assert ("file", "write", "/tmp/stale.lock", "unlink") in found
    # reading a file is not a write
    assert not any(kind == "file" and op == "write" and detail == "/etc/shop.conf" for kind, op, detail, _ in found)


def test_a_sendmail_pipe_is_an_email_not_a_file(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Shop/Mail.pm",
        """package Shop::Mail;

sub send {
    my $class = shift;
    open(my $mail, '|-', '/usr/sbin/sendmail', '-t') or die $!;
    print $mail "To: customer@example.com\\n\\nhello\\n";
    close $mail;
}

1;
""",
    )
    assert effects(result) == [("email", "write", "/usr/sbin/sendmail -t", "open")]


def test_parse_failure_is_recorded_not_fatal(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/Shop/Broken.pm",
        """package Shop::Broken;
sub total {
    my $x = ;
}
1;
""",
    )
    assert result.module.parse_error is not None
    assert result.module.language == "perl"


def test_a_file_that_is_only_a_template_still_parses(tmp_path: Path):
    result = analyze(
        tmp_path,
        "share/skel/lib/App.pm",
        """package App;
use Dancer2;

get '/' => sub { template 'index' };

true;
""",
    )
    assert result.module.parse_error is None
    assert [e.path for e in result.entry_points] == ["/"]


def test_pipeline_resolves_a_helper_and_calls_the_flow_high_risk(tmp_path: Path):
    root = tmp_path / "shop"
    (root / "lib" / "Shop" / "Controller").mkdir(parents=True)
    (root / "lib" / "Shop" / "Service").mkdir(parents=True)
    (root / "lib" / "Shop.pm").write_text(
        """package Shop;
use Mojo::Base 'Mojolicious';

sub startup {
    my $self = shift;
    my $r    = $self->routes;
    my $admin = $r->under('/admin')->to('auth#check');
    $admin->get('/orders')->to('orders#index');
    $admin->post('/orders/:id/refund')->to('orders#refund');
}

1;
"""
    )
    (root / "lib" / "Shop" / "Controller" / "Orders.pm").write_text(
        """package Shop::Controller::Orders;
use Mojo::Base 'Mojolicious::Controller';

sub index {
    my $self = shift;
    $self->render(json => Shop::Service::Reports::open_orders($self->param('status')));
}

sub refund {
    my $self = shift;
    $self->render(json => Shop::Service::Refunds::refund($self->param('id')));
}

1;
"""
    )
    (root / "lib" / "Shop" / "Service" / "Refunds.pm").write_text(
        """package Shop::Service::Refunds;
use DBI;
use LWP::UserAgent;

sub refund {
    my ($class, $id) = @_;
    my $dbh = DBI->connect("dbi:Pg:dbname=shop");
    $dbh->do("UPDATE orders SET status = 'refunded' WHERE id = ?", undef, $id);
    my $ua = LWP::UserAgent->new;
    $ua->post('https://pay.example.com/refunds', ['id' => $id]);
    return 1;
}

1;
"""
    )
    (root / "lib" / "Shop" / "Service" / "Reports.pm").write_text(
        """package Shop::Service::Reports;
use DBI;

sub open_orders {
    my ($class, $status) = @_;
    my $dbh = DBI->connect("dbi:Pg:dbname=shop");
    my $sth = $dbh->prepare("SELECT id FROM orders WHERE status = ?");
    $sth->execute($status);
    return [];
}

1;
"""
    )
    analysis = run_analysis(root)
    flows = {f.entry_name: f for f in analysis.flows}
    refund = flows["POST /admin/orders/{id}/refund"]
    assert refund.risk == "high_risk"
    assert refund.authenticated is True
    assert any("external service" in reason.text for reason in refund.reasons)
    assert any(step.kind == "call" and step.function.endswith("Refunds.refund") for step in refund.steps)
    assert flows["GET /admin/orders"].risk == "read_only"


def test_a_broken_grammar_does_not_take_down_the_other_analyzers(monkeypatch):
    """A tree-sitter release that rejects the Perl grammar must not stop analyze."""
    import tree_sitter
    import tree_sitter_perl

    from legacy2mcp.analysis.analyzers import default_analyzers

    real_language = tree_sitter.Language
    perl_grammar = tree_sitter_perl.language()

    def rejects_the_perl_grammar(value=None, *args, **kwargs):
        if value == perl_grammar:
            raise RuntimeError("int argument support was removed")
        return real_language(value, *args, **kwargs)

    monkeypatch.setattr(tree_sitter, "Language", rejects_the_perl_grammar)

    languages = [analyzer.languages for analyzer in default_analyzers()]
    assert ("perl",) not in languages
    assert ("python",) in languages
