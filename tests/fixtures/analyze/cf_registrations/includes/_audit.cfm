<cfquery datasource="#this.datasource#">
  INSERT INTO audit_log (actor, action, happened_at)
  VALUES ('#cgi.remote_user#', 'admin-view', #now()#)
</cfquery>
