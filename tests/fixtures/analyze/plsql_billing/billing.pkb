CREATE OR REPLACE PACKAGE BODY billing AS
    PROCEDURE remove_invoice IS
    BEGIN
        DELETE FROM invoices WHERE status = 'cancelled';
    END remove_invoice;

    FUNCTION get_balance RETURN NUMBER IS
        result NUMBER;
    BEGIN
        SELECT SUM(balance)
        INTO result
        FROM accounts;

        RETURN result;
    END get_balance;

    PROCEDURE record_invoice IS
    BEGIN
        INSERT INTO invoices (amount, status)
        VALUES (100, 'pending');
    END record_invoice;

    PROCEDURE cancel_invoice IS
    BEGIN
        remove_invoice;
    END cancel_invoice;
END billing;
/
