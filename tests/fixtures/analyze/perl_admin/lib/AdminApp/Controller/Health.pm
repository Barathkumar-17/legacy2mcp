package AdminApp::Controller::Health;
use Mojo::Base 'Mojolicious::Controller';

# GET /health
sub check {
    my $self = shift;
    $self->render(json => { status => 'ok' });
}

1;
