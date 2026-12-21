package AdminApp::Controller::Reports;
use Mojo::Base 'Mojolicious::Controller';

# GET /admin/reports/export
sub export {
    my $self = shift;
    my $rows = AdminApp::Service::Reports::open_orders('open');
    $self->res->headers->content_disposition('attachment; filename="orders.csv"');
    $self->render(json => $rows);
}

1;
