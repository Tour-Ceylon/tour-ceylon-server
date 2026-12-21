from sqlalchemy import BigInteger, Column, DateTime, Text, func

from app.models.base import Base


class StorageUrlRewriteLog(Base):
    """Audit log of every stored URL/key rewritten during the Cloudinary -> R2 cutover."""

    __tablename__ = "storage_url_rewrite_log"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    table_name = Column(Text, nullable=False)
    pk = Column(Text, nullable=False)
    column_name = Column(Text, nullable=False)
    json_path = Column(Text, nullable=True)
    old_value = Column(Text, nullable=False)
    new_value = Column(Text, nullable=False)
    rewritten_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
