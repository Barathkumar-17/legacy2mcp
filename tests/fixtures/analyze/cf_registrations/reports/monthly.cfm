<cfquery name="totals" datasource="#this.datasource#">
  SELECT event_id, COUNT(id) AS registrations FROM registrations GROUP BY event_id
</cfquery>
<cfoutput>#totals.recordCount# events</cfoutput>
