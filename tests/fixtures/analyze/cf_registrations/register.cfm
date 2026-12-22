<cfparam name="form.eventId" default="">
<cfparam name="form.email" default="">
<cfset registrationService = createObject("component", "model.RegistrationService")>
<cfif len(form.email)>
  <cfset newId = registrationService.register(form.eventId, form.email)>
  <cflocation url="thanks.cfm?id=#newId#">
</cfif>
