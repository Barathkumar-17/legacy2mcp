<cfparam name="url.id" default="0">
<cfquery name="registration" datasource="#this.datasource#">
  SELECT r.id, e.title FROM registrations r JOIN events e ON e.id = r.event_id WHERE r.id = <cfqueryparam value="#url.id#" cfsqltype="cf_sql_integer">
</cfquery>
<p>Thanks for registering for <cfoutput>#registration.title#</cfoutput>.</p>
<cf_status_badge seats="12">
<cfmodule name="status_badge" seats="3">
