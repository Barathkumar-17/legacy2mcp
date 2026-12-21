BEGIN
    ORDS.DEFINE_MODULE(
        p_module_name => 'billing',
        p_base_path => '/billing/'
    );

    ORDS.DEFINE_TEMPLATE(
        p_module_name => 'billing',
        p_pattern => 'invoices'
    );

    ORDS.DEFINE_HANDLER(
        p_module_name => 'billing',
        p_pattern => 'invoices',
        p_method => 'GET',
        p_source => 'SELECT amount, status FROM invoices'
    );

    ORDS.DEFINE_HANDLER(
        p_module_name => 'billing',
        p_pattern => 'invoices',
        p_method => 'POST',
        p_source_type => ORDS.source_type_plsql,
        p_source => q'[
            BEGIN
                billing.record_invoice;
            END;
        ]'
    );

    ORDS.DEFINE_TEMPLATE(
        p_module_name => 'billing',
        p_pattern => 'invoices/cancelled'
    );

    ORDS.DEFINE_HANDLER(
        p_module_name => 'billing',
        p_pattern => 'invoices/cancelled',
        p_method => 'DELETE',
        p_source_type => ORDS.source_type_plsql,
        p_source => q'[
            BEGIN
                billing.cancel_invoice;
            END;
        ]'
    );
END;
/
