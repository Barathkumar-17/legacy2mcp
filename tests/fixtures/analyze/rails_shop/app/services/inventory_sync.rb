# Pushes one order to the warehouse system.
class InventorySync
  def initialize(order)
    @order = order
  end

  def call
    Net::HTTP.post(URI("https://inventory.example.com/items"), payload, "Content-Type" => "application/json")
  end

  def payload
    { order_id: @order.id }.to_json
  end
end
