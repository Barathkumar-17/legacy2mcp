component output="false" {
    property name="datasource";

    public void function sendSummary(required string to, required string body) {
        cfmail(to=arguments.to, from="reports@example.com", subject="Registration summary") {
            writeOutput(arguments.body);
        }
        fileWrite("/var/log/reports.log", arguments.to);
    }

    public void function postSummary(required string endpoint, required string body) {
        var req = new http(url=arguments.endpoint, method="post");
        req.send();
        queryExecute("INSERT INTO mail_log (address) VALUES ('#arguments.body#')");
    }

    remote struct function health() {
        return { "ok": true };
    }
}
