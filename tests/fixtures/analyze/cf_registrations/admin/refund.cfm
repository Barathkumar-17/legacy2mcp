<cflogin>
  <cfif NOT isUserLoggedIn()>
    <cflocation url="/login.cfm">
  </cfif>
</cflogin>
<cfparam name="url.registrationId" default="0">
<cfparam name="url.email" default="">
<cfinclude template="../includes/_audit.cfm">
<cfset registrationService = createObject("component", "model.RegistrationService")>
<cfset refunded = registrationService.refund(url.registrationId)>
<cfmail to="#url.email#" from="events@example.com" subject="Your refund">
  Your registration has been refunded.
</cfmail>
