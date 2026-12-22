<cfinclude template="../includes/_auth.cfm">
<cfquery name="totals" datasource="#this.datasource#">
  SELECT e.title, COUNT(r.id) AS registrations
  FROM events e LEFT JOIN registrations r ON r.event_id = e.id
  GROUP BY e.title
</cfquery>
<cfoutput query="totals">#totals.title#: #totals.registrations#</cfoutput>
