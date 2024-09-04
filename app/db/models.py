from sqlalchemy import Column, BigInteger, String, Boolean, DateTime, Integer, Text, Float, ForeignKey
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from db.base import Base


class Advertisement(Base):
    __tablename__ = 'ads'

    id = Column(Integer, primary_key=True, autoincrement=True)
    title = Column(String, nullable=False)
    description = Column(Text, nullable=False)
    price = Column(Float, nullable=False)
    location = Column(String, nullable=False)
    contact_info = Column(String, nullable=False)
    is_moderated = Column(Boolean, default=False)

    owner_id = Column(Integer, ForeignKey('users.user_id'), nullable=False)
    owner = relationship("User", back_populates="ads")

    feedbacks = relationship("Feedback", back_populates="ad")
    images = relationship("AdvertisementImage", back_populates="ad", cascade="all, delete-orphan")

    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())


class AdvertisementImage(Base):
    __tablename__ = 'ad_images'

    id = Column(Integer, primary_key=True, autoincrement=True)
    ad_id = Column(Integer, ForeignKey('ads.id'), nullable=False)
    image_url = Column(String, nullable=False)

    ad = relationship("Advertisement", back_populates="images")


class User(Base):
    __tablename__ = 'users'

    user_id = Column(BigInteger, primary_key=True)
    username = Column(String(32), nullable=True)
    first_name = Column(String(256), nullable=False)
    last_name = Column(String(256), nullable=True)

    is_blocked_bot = Column(Boolean, default=False)
    is_banned = Column(Boolean, default=False)

    is_admin = Column(Boolean, default=False)
    is_moderator = Column(Boolean, default=False)

    ads = relationship("Advertisement", back_populates="owner")
    feedbacks = relationship("Feedback", back_populates="user")
    notifications = relationship("Notification", back_populates="user")

    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())

    def __repr__(self):
        return f'@{self.username}' if self.username else f'{self.user_id}'


class Feedback(Base):
    __tablename__ = 'feedbacks'

    id = Column(Integer, primary_key=True, autoincrement=True)
    content = Column(Text, nullable=False)
    rating = Column(Integer, nullable=True)  # например, от 1 до 5
    ad_id = Column(Integer, ForeignKey('ads.id'), nullable=True)
    user_id = Column(Integer, ForeignKey('users.user_id'), nullable=False)

    user = relationship("User", back_populates="feedbacks")
    ad = relationship("Advertisement", back_populates="feedbacks")


class Notification(Base):
    __tablename__ = 'notifications'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.user_id'), nullable=False)
    message = Column(String, nullable=False)
    is_read = Column(Boolean, default=False)

    user = relationship("User", back_populates="notifications")

