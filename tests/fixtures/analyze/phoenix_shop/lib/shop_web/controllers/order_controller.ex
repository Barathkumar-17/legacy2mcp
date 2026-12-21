defmodule ShopWeb.OrderController do
  def index(conn, _params), do: Shop.Orders.list()

  def create(conn, params) do
    Shop.Orders.create(params)
  end

  def quick_create(conn, params), do: Shop.Orders.quick_create(params)

  def update(conn, params), do: Shop.Orders.update(params["id"], params)
end
