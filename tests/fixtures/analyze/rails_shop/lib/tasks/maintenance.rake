namespace :maintenance do
  desc "Delete carts abandoned more than 30 days ago"
  task purge_carts: :environment do
    Cart.where("created_at < ?", 30.days.ago).delete_all
  end
end
