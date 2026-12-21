package AdminApp::Service::Refunds;
# Refund path shared by the console and the nightly job.
use strict;
use warnings;
use DBI;
use LWP::UserAgent;
use Email::Sender::Simple qw(sendmail);
use Email::Simple;

sub refund {
    my ($class, $order_id, $amount_cents) = @_;

    my $dbh = DBI->connect("dbi:Pg:dbname=shop", "admin", $ENV{PGPASSWORD});
    my $sth = $dbh->prepare("SELECT payment_token FROM orders WHERE id = ?");
    $sth->execute($order_id);
    my ($token) = $sth->fetchrow_array;

    my $ua = LWP::UserAgent->new;
    my $res = $ua->post('https://pay.example.com/v1/refunds', [
        token  => $token,
        amount => $amount_cents,
    ]);
    return 0 unless $res->is_success;

    $dbh->do("UPDATE orders SET status = 'refunded' WHERE id = ?", undef, $order_id);

    my $email = Email::Simple->create(
        header => [ To => 'customer@example.com', Subject => 'Your refund' ],
        body   => "Order $order_id has been refunded.\n",
    );
    sendmail($email);

    open(my $log, '>>', "/var/log/admin/refunds.log") or die $!;
    print $log "refunded $order_id $amount_cents\n";
    close $log;

    return 1;
}

1;
