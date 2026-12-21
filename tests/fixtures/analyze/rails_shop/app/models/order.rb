class Order < ApplicationRecord
  has_many :line_items

  def total_cents
    line_items.sum(:amount_cents)
  end

  def self.prune_abandoned
    where("created_at < ?", 30.days.ago).delete_all
  end
end
