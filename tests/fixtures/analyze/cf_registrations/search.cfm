<cfparam name="url.q" default="">
<!--- The literal text around the hole still names the verb and the table. --->
<cfquery name="matches" datasource="#this.datasource#">
  SELECT id, title FROM events WHERE title LIKE '%#url.q#%'
</cfquery>
<cfquery name="exact" datasource="#this.datasource#">
  SELECT id, title FROM events WHERE id = <cfqueryparam value="#url.q#" cfsqltype="cf_sql_integer">
</cfquery>
<cfoutput>#matches.recordCount# matches</cfoutput>
