<cfcomponent output="false">
  <cffunction name="before" access="public" returntype="void">
    <cfargument name="rc" type="struct" required="true">
    <cfset rc.heading = "Registrations">
  </cffunction>

  <cffunction name="create" access="public" returntype="void">
    <cfargument name="rc" type="struct" required="true">
    <cfset rc.id = getInstance("model.RegistrationService").register(rc.eventId, rc.email)>
  </cffunction>
</cfcomponent>
