CREATE OR REPLACE PACKAGE billing AS
    FUNCTION get_balance RETURN NUMBER;
    PROCEDURE record_invoice;
    PROCEDURE cancel_invoice;
END billing;
/
