require "sinatra"
require "json"

before do
  authenticate!
end

# GET /items
get "/items" do
  Item.all.to_json
end

# GET /items/:id
get "/items/:id" do
  Item.find(params[:id]).to_json
end

# POST /items
post "/items" do
  item = Item.create!(name: params[:name], price_cents: params[:price_cents])
  File.write("/tmp/last_item.json", item.to_json)
  item.to_json
end

# DELETE /items/:id
delete "/items/:id" do
  Item.find(params[:id]).destroy
  "deleted"
end
