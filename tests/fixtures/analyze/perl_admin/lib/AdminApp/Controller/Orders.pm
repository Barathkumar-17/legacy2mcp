package AdminApp::Controller::Orders;
use Mojo::Base 'Mojolicious::Controller';

# GET /admin/orders
sub index {
    my $self  = shift;
    my $rows  = AdminApp::Service::Reports::open_orders($self->param('status'));
    $self->render(json => $rows);
}

# GET /admin/orders/:id
sub show {
    my $self = shift;
    my $dbh  = AdminApp::Service::Reports::dbh();
    my $sth  = $dbh->prepare("SELECT * FROM orders WHERE id = ?");
    $sth->execute($self->param('id'));
    $self->render(json => $sth->fetchrow_hashref);
}

# POST /admin/orders/:id/refund
sub refund {
    my $self = shift;
    my $ok   = AdminApp::Service::Refunds::refund($self->param('id'), $self->param('amount_cents'));
    $self->render(json => { refunded => $ok });
}

1;
