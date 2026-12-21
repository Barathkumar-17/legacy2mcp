every 1.day, at: "3:00 am" do
  runner "Order.prune_abandoned"
end
