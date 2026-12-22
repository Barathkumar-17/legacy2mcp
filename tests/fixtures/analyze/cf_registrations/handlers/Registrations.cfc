<cfcomponent extends="coldbox.system.EventHandler" output="false">
  <cffunction name="index" access="public" returntype="void">
    <cfargument name="event" type="any" required="true">
    <cfargument name="rc" type="struct" required="true">
    <cfset rc.registrations = getInstance("model.RegistrationService").listForEvent(rc.eventId)>
    <cfset event.setView("registrations/index")>
  </cffunction>

  <cffunction name="cancel" access="public" returntype="void">
    <cfargument name="event" type="any" required="true">
    <cfset var id = event.getValue("id")>
    <cfset getInstance("model.RegistrationService").cancel(id)>
    <cfset event.setView("registrations/cancelled")>
  </cffunction>

  <cffunction name="onMissingAction" access="public" returntype="void">
    <cfargument name="event" type="any" required="true">
  </cffunction>
</cfcomponent>
