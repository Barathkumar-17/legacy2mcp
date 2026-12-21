#!/usr/bin/perl
# Small Dancer2 app the ops team uses for status and customer sync.
use strict;
use warnings;
use Dancer2;
use AdminApp::Service::Reports;

get '/status' => sub {
    return to_json({ ok => 1 });
};

post '/sync' => sub {
    AdminApp::Service::Reports->sync_customers;
    return to_json({ synced => 1 });
};

dance;
