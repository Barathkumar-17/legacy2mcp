package AdminApp::Service::Reports;
# Read-only queries shared by the controller and the CGI report.
use strict;
use warnings;
use DBI;

my $DBH;

sub dbh {
    my $class = shift;
    $DBH ||= DBI->connect("dbi:Pg:dbname=shop", "report", $ENV{PGPASSWORD});
    return $DBH;
}

sub open_orders {
    my ($class, $status) = @_;
    my $dbh = $class->dbh;
    my $sth = $dbh->prepare("SELECT id, total_cents FROM orders WHERE status = ?");
    $sth->execute($status || 'open');
    my @rows;
    while (my $row = $sth->fetchrow_hashref) {
        push @rows, $row;
    }
    return \@rows;
}

sub sync_customers {
    my $class = shift;
    my $dbh   = $class->dbh;
    $dbh->do("INSERT INTO customer_sync (ran_at) VALUES (now())");
    return 1;
}

1;
