<cflogin>
  <cfif NOT isUserLoggedIn()>
    <cflocation url="/login.cfm" addtoken="false">
  </cfif>
</cflogin>
