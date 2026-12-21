package AdminApp;
# The admin console's front door: a Mojolicious route table.
use Mojo::Base 'Mojolicious';

sub startup {
    my $self = shift;
    my $r    = $self->routes;

    $r->get('/health')->to('health#check');

    my $admin = $r->under('/admin')->to('auth#check');
    $admin->get('/orders')->to('orders#index');
    $admin->get('/orders/:id')->to('orders#show');
    $admin->post('/orders/:id/refund')->to('orders#refund');
    $admin->get('/reports/export')->to('reports#export');
}

1;
