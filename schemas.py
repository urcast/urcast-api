from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, EmailStr, Field
from typing import Literal


# ---------- User ----------

class UserBase(BaseModel):
    username: str = Field(min_length=3, max_length=100)
    email: EmailStr = Field(max_length=255)

class UserCreate(UserBase):
    password: str = Field(min_length=8, max_length=72)

class UserUpdate(BaseModel):
    username: str | None = Field(default=None, min_length=3, max_length=100)
    email: EmailStr | None = Field(default=None, max_length=255)

class UserResponse(UserBase):
    model_config = ConfigDict(from_attributes=True)

    user_id: int
    role: str
    created_at: datetime

class UserLogin(BaseModel):
    email: EmailStr
    password: str

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class PasswordChange(BaseModel):
    current_password: str = Field(min_length=1, max_length=72)
    new_password: str = Field(min_length=8, max_length=72)


# ---------- Node ----------

class NodeBase(BaseModel):
    node_name: str = Field(min_length=1, max_length=100)
    latitude: Decimal | None = None
    longitude: Decimal | None = None
    location_name: str | None = Field(default=None, max_length=150)


class NodeCreate(NodeBase):
    pass


class NodeUpdate(BaseModel):
    node_name: str | None = Field(default=None, min_length=1, max_length=100)
    latitude: Decimal | None = None
    longitude: Decimal | None = None
    location_name: str | None = Field(default=None, max_length=150)


class NodeResponse(NodeBase):
    model_config = ConfigDict(from_attributes=True)

    node_id: int
    user_id: int
    status: str
    installed_at: datetime | None
    last_seen: datetime | None


# ---------- Weather Reading ----------

class ReadingBase(BaseModel):
    temperature: Decimal | None = None
    humidity: Decimal | None = None
    pressure: Decimal | None = None
    light_level: Decimal | None = None


class ReadingCreate(ReadingBase):
    node_id: int

class NodeReadingCreate(ReadingBase):
    pass

class ReadingUpdate(BaseModel):
    pass


class ReadingResponse(ReadingBase):
    model_config = ConfigDict(from_attributes=True)

    reading_id: int
    node_id: int
    recorded_at: datetime


# ---------- Resolved Weather Conditions ----------

class NodeMeasurements(BaseModel):
    temperature: Decimal | None
    humidity: Decimal | None
    pressure: Decimal | None
    light_level: Decimal | None


class ExternalWeather(BaseModel):
    temperature: Decimal | None
    humidity: Decimal | None
    pressure: Decimal | None
    cloud_cover: Decimal | None
    precipitation: Decimal | None
    weather_code: int | None
    is_day: bool | None
    wind_speed: Decimal | None


class ConditionsResponse(BaseModel):
    reading_id: int | None
    recorded_at: datetime | None
    condition: str
    condition_source: Literal["node", "api", "unknown"]
    node_condition: str | None
    api_condition: str | None
    matches: bool | None
    node: NodeMeasurements
    api: ExternalWeather | None
    differences: list[str]
    api_filled: list[str]
    notes: list[str]


class NodeConditionsResponse(BaseModel):
    node_id: int
    history_hours: int
    count: int
    readings: list[ConditionsResponse]


# ---------- Forecast ----------

class HourlyForecastItem(BaseModel):
    time: datetime
    condition: str | None
    weather_code: int | None
    temperature: Decimal | None
    humidity: Decimal | None
    pressure: Decimal | None
    precipitation: Decimal | None
    cloud_cover: Decimal | None
    wind_speed: Decimal | None
    is_day: bool | None


class HourlyForecastResponse(BaseModel):
    node_id: int
    hours: int
    count: int
    items: list[HourlyForecastItem]


class DailyForecastItem(BaseModel):
    date: date
    condition: str | None
    weather_code: int | None
    temperature_max: Decimal | None
    temperature_min: Decimal | None
    precipitation: Decimal | None
    wind_speed: Decimal | None


class DailyForecastResponse(BaseModel):
    node_id: int
    days: int
    count: int
    items: list[DailyForecastItem]


# ---------- Hourly Summary ----------

class HourlySummaryResponse(BaseModel):
    summary_id: int
    node_id: int
    hour_start: datetime
    avg_temperature: Decimal | None
    avg_humidity: Decimal | None
    avg_pressure: Decimal | None
    avg_light_level: Decimal | None
    min_temperature: Decimal | None
    max_temperature: Decimal | None
    reading_count: int
    model_config = ConfigDict(from_attributes=True)


# ---------- Daily Summary ----------

class DailySummaryResponse(BaseModel):
    date: date
    avg_temperature: Decimal | None
    avg_humidity: Decimal | None
    avg_pressure: Decimal | None
    avg_light_level: Decimal | None
    min_temperature: Decimal | None
    max_temperature: Decimal | None
    reading_count: int

# ---------- Node Diagnostic ----------

class DiagnosticBase(BaseModel):
    uptime: int | None = None
    wifi_connected: bool | None = None
    dht22_status: bool | None = None
    pressure_sensor_status: bool | None = None
    light_sensor_status: bool | None = None
    gps_status: bool | None = None


class DiagnosticCreate(DiagnosticBase):
    node_id: int

class NodeDiagnosticCreate(DiagnosticBase):
    pass

class DiagnosticUpdate(DiagnosticBase):
    pass


class DiagnosticResponse(DiagnosticBase):
    model_config = ConfigDict(from_attributes=True)

    diagnostic_id: int
    node_id: int
    recorded_at: datetime


# ---------- Favourite ----------

class FavouriteCreate(BaseModel):
    node_id: int


class FavouriteResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    user_id: int
    node_id: int


# ---------- Alert ----------

class AlertBase(BaseModel):
    node_id: int
    measurement_type: Literal["temperature", "humidity", "pressure", "light_level"]
    comparison_operator: Literal[">", "<", ">=", "<=", "=="]
    threshold_value: Decimal
    enabled: bool = True


class AlertCreate(AlertBase):
    pass


class AlertUpdate(BaseModel):
    measurement_type: Literal["temperature", "humidity", "pressure", "light_level"] | None = None
    comparison_operator: Literal[">", "<", ">=", "<=", "=="] | None = None
    threshold_value: Decimal | None = None
    enabled: bool | None = None


class AlertResponse(AlertBase):
    model_config = ConfigDict(from_attributes=True)

    alert_id: int
    user_id: int
    created_at: datetime


# ---------- Alert Notification ----------

class FcmTokenRequest(BaseModel):
    fcm_token: str