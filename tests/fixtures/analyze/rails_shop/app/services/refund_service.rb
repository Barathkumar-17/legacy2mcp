# Moves money back to the customer and records it.
class RefundService
  def initialize(order)
    @order = order
  end

  def refund(amount_cents)
    Stripe::Refund.create(payment_intent: @order.payment_intent, amount: amount_cents)
    @order.update!(status: "refunded")
    AuditLog.create!(event: "order_refunded", order_id: @order.id)
  end
end
