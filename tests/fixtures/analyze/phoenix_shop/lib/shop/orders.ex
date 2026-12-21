defmodule Shop.Orders do
  alias Shop.Repo
  def list, do: Repo.all(Order)

  def create(attrs) do
    with {:ok, order} <- Repo.insert(Order.changeset(%Order{}, attrs)) do
      Shop.Payments.charge(order)
      Shop.Mailer.receipt(order)
      {:ok, order}
    end
  end

  def quick_create(attrs), do: Repo.insert(Order.changeset(%Order{}, attrs))

  def update(id, attrs), do: Repo.update(Repo.get(Order, id), attrs)
  defp lookup(id), do: Repo.one(Order.by_id(id))
end
