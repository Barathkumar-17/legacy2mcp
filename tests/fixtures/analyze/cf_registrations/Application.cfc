<cfcomponent output="false">
  <cfset this.name = "cfRegistrations">
  <cfset this.datasource = "registrations">
  <cfset this.sessionManagement = true>

  <cffunction name="onRequestStart" access="public" returntype="boolean">
    <cfargument name="targetPage" type="string" required="true">
    <!--- The conference site is public except for admin/, which each admin
          page guards itself. --->
    <cfreturn true>
  </cffunction>
</cfcomponent>
