<cfparam name="url.track" default="all">
<cfquery name="events" datasource="#this.datasource#">
  SELECT id, title, starts_on, seats_left
  FROM events
  WHERE active = 1
  ORDER BY starts_on
</cfquery>
<cfoutput>
  <h1>Upcoming events</h1>
  <cfif url.track NEQ "all"><p>Track: #url.track#</p></cfif>
  <cfloop query="events">
    <li><a href="event.cfm?id=#events.id#">#events.title#</a></li>
  </cfloop>
</cfoutput>
