defmodule Shop.Workers.ReconcileWorker do
  use Oban.Worker, queue: :default
  def perform(_job), do: Repo.transaction(fn -> Repo.all(Order) end)
end
