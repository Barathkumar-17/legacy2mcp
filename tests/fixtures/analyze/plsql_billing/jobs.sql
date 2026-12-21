BEGIN
    DBMS_SCHEDULER.CREATE_JOB(
        job_name => 'notify_billing_team',
        job_type => 'PLSQL_BLOCK',
        job_action => q'[
            BEGIN
                UTL_MAIL.SEND(
                    sender => 'billing@example.com',
                    recipients => 'team@example.com',
                    subject => 'Billing report'
                );
            END;
        ]',
        enabled => FALSE
    );
END;
/
