module Admin
  # Back-office reporting.
  class ReportsController < ApplicationController
    before_action :authenticate_user!
    before_action :require_admin

    # GET /admin/reports
    def index
      @reports = Report.order(created_at: :desc).limit(50)
    end

    private

    def require_admin
      redirect_to root_path unless current_user.admin?
    end
  end
end
