<cfcomponent output="false">
  <cffunction name="refund" access="public" returntype="boolean">
    <cfargument name="registrationId" type="numeric" required="true">
    <cfstoredproc procedure="dbo.RegistrationChargeId" datasource="registrations">
      <cfprocparam type="in" cfsqltype="cf_sql_integer" value="#arguments.registrationId#">
      <cfprocresult name="charge">
    </cfstoredproc>
    <cfhttp url="https://api.stripe.com/v1/refunds" method="post" result="response">
      <cfhttpparam type="header" name="Authorization" value="Bearer #variables.stripeKey#">
      <cfhttpparam type="formfield" name="charge" value="#charge.charge_id#">
    </cfhttp>
    <cfreturn response.statusCode EQ 200>
  </cffunction>
</cfcomponent>
