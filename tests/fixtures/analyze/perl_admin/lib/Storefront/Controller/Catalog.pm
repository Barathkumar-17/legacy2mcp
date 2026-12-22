package Storefront::Controller::Catalog;
# The customer-facing catalogue, still on Catalyst.
use Moose;
use namespace::autoclean;
BEGIN { extends 'Catalyst::Controller'; }

sub authz : Chained('/') : PathPart('') : CaptureArgs(0) {
    my ($self, $c) = @_;
    $c->authenticate({ username => $c->req->params->{user} });
}

sub base : Chained('authz') : PathPart('catalog') : CaptureArgs(0) {
    my ($self, $c) = @_;
    $c->stash(catalog => $c->model('DB::Catalog'));
}

sub list : Chained('base') : PathPart('') : Args(0) {
    my ($self, $c) = @_;
    $c->stash(items => [$c->model('DB::Catalog')->search({ active => 1 })]);
}

sub item : Chained('base') : PathPart('item') : Args(1) {
    my ($self, $c, $sku) = @_;
    $c->stash(item => $c->model('DB::Catalog')->find($sku));
}

1;
