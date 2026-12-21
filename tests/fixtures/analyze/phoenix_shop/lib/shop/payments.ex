defmodule Shop.Payments do
  def charge(order), do: Stripe.PaymentIntent.create(%{amount: order.total})
  def notify(url), do: Req.post(url, json: %{status: "paid"})
  def export(path, body), do: File.write(path, body)
end
