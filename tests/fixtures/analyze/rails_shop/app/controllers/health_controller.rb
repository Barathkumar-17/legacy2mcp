# Liveness probe for the load balancer.
class HealthController < ApplicationController
  skip_before_action :authenticate_user!

  # GET /health
  def check
    render json: { status: "ok", orders: Order.count }
  end
end
