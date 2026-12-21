class ProfilesController < ApplicationController
  before_action :authenticate_user!, except: [:update]
  skip_before_action :authenticate_user!, only: [:update]

  # GET /profile
  def show
    @profile = Profile.find_by(user_id: current_user.id)
  end

  # PATCH/PUT /profile
  def update
    @profile = Profile.find_by(user_id: current_user.id)
    @profile.update!(profile_params)
  end

  private

  def profile_params
    params.require(:profile).permit(:display_name, :time_zone)
  end
end
