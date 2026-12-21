<cfparam name="url.id" default="0">
<cfquery name="event" datasource="#this.datasource#">
  SELECT id, title, description, seats_left FROM events WHERE id = <cfqueryparam value="#url.id#" cfsqltype="cf_sql_integer">
</cfquery>
<cfoutput>#event.title#</cfoutput>
