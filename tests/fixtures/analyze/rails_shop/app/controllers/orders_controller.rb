# The customer-facing half of the shop.
class OrdersController < ApplicationController
  before_action :authenticate_user!
  before_action :set_order, only: [:refund]

  # GET /orders
  def index
    @orders = Order.where(status: params[:status]).order(created_at: :desc)
  end

  # GET /orders/:id
  def show
    @order = Order.find(params[:id])
  end

  # POST /orders
  def create
    order = Order.create!(order_params.merge(coupon_code: params[:coupon_code]))
    OrderMailer.confirmation(order).deliver_later
    redirect_to order
  end

  # POST /orders/:id/refund
  def refund
    RefundService.new(@order).refund(params[:amount_cents])
    redirect_to @order
  end

  private

  def set_order
    @order = Order.find(params[:id])
  end

  def order_params
    params.require(:order).permit(:customer_email, :amount_cents)
  end
end
