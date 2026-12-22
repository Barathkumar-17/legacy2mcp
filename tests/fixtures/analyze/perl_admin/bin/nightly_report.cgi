#!/usr/bin/perl
# Nightly sales report, still driven by the ops crontab. Reads only.
use strict;
use warnings;
use CGI qw(:standard);
use DBI;

my $q    = CGI->new;
my $day  = $q->url_param('day') || 'yesterday';
my $dbh  = DBI->connect("dbi:Pg:dbname=shop", "report", $ENV{PGPASSWORD});
my $sth  = $dbh->prepare("SELECT order_id, total_cents FROM orders WHERE created_at::date = ?");
$sth->execute($day);

print $q->header('text/csv');
while (my ($id, $total) = $sth->fetchrow_array) {
    print "$id,$total\n";
}
$dbh->disconnect;
