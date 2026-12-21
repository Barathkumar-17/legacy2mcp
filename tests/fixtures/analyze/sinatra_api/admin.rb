require "sinatra"

class AdminApp < Sinatra::Base
  before { authorize_admin! }

  # GET /admin/stats
  get "/admin/stats" do
    Report.count.to_json
  end
end
