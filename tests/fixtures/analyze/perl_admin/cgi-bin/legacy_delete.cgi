#!/usr/bin/perl
# Old admin page that still hard-deletes an order. No login check anywhere:
# it relies on the web server's IP allowlist, which nothing in the code shows.
use strict;
use warnings;
use CGI;
use DBI;

my $q   = CGI->new;
my $id  = $q->param('id');
my $dbh = DBI->connect("dbi:Pg:dbname=shop", "admin", $ENV{PGPASSWORD});

print $q->header('text/plain');
$dbh->do("DELETE FROM orders WHERE id = ?", undef, $id);
print "deleted $id\n";
