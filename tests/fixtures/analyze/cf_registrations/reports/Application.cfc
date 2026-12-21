<cfcomponent output="false">
  <cffunction name="onRequestStart" access="public" returntype="boolean">
    <cfargument name="targetPage" type="string" required="true">
    <cfset var who = getAuthUser()>
    <cfreturn true>
  </cffunction>
</cfcomponent>
