Rails.application.routes.draw do
  resources :orders, only: [:index, :show, :create] do
    member do
      post :refund
    end
  end

  resource :profile, only: [:show, :update]

  namespace :admin do
    resources :reports, only: [:index]
  end

  get "/health", to: "health#check"
  get "/legacy_orders" => "orders#index"
end
