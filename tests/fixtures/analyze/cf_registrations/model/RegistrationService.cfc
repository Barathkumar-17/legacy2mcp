<cfcomponent output="false">
  <cfset variables.datasource = "registrations">

  <cffunction name="register" access="public" returntype="numeric" hint="Registers an attendee and returns the new id.">
    <cfargument name="eventId" type="numeric" required="true">
    <cfargument name="email" type="string" required="true">
    <cfquery name="inserted" datasource="#variables.datasource#">
      INSERT INTO registrations (event_id, email, created_at)
      VALUES (<cfqueryparam value="#arguments.eventId#" cfsqltype="cf_sql_integer">,
              <cfqueryparam value="#arguments.email#" cfsqltype="cf_sql_varchar">,
              #now()#)
    </cfquery>
    <cfquery name="newId" datasource="#variables.datasource#">SELECT MAX(id) AS id FROM registrations</cfquery>
    <cfreturn newId.id>
  </cffunction>

  <cffunction name="refund" access="public" returntype="boolean">
    <cfargument name="registrationId" type="numeric" required="true">
    <cfset var gateway = createObject("component", "services.PaymentGateway")>
    <cfset var charged = gateway.refund(arguments.registrationId)>
    <cfquery datasource="#variables.datasource#">
      UPDATE registrations SET refunded = 1, refunded_at = #now()# WHERE id = #arguments.registrationId#
    </cfquery>
    <cfreturn charged>
  </cffunction>

  <cffunction name="listForEvent" access="public" returntype="query" hint="Every registration for one event.">
    <cfargument name="eventId" type="numeric" required="true">
    <cfquery name="rows" datasource="#variables.datasource#">
      SELECT id, email, created_at FROM registrations WHERE event_id = <cfqueryparam value="#arguments.eventId#" cfsqltype="cf_sql_integer">
    </cfquery>
    <cfreturn rows>
  </cffunction>

  <cffunction name="cancel" access="public" returntype="void">
    <cfargument name="registrationId" type="numeric" required="true">
    <cfquery datasource="#variables.datasource#">
      DELETE FROM registrations WHERE id = #arguments.registrationId#
    </cfquery>
  </cffunction>
</cfcomponent>
