defmodule ShopWeb.Router do
  use Phoenix.Router
  alias ShopWeb.OrderController
  alias ShopWeb.SessionController

  pipeline :auth do
    plug ShopWeb.Auth
  end

  scope "/api" do
    get "/orders", OrderController, :index
    post "/orders/quick", OrderController, :quick_create
    scope "/admin" do
      pipe_through [:auth]
      post "/orders", OrderController, :create
    end
    pipe_through :auth
    put "/orders/:id", OrderController, :update
    resources "/users", UserController
  end

  post "/login", SessionController, :create
end
