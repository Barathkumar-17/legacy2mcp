# Pushes unsynced orders to the warehouse every night.
class NightlySyncJob < ApplicationJob
  queue_as :default

  def perform
    Order.where(synced: false).find_each do |order|
      InventorySync.new(order).call
    end
  end
end
