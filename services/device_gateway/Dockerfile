# Use official lightweight Python 3.11 image
FROM python:3.11-slim

# Prevent Python from writing .pyc files and enable unbuffered console logs
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Set working directory inside the container
WORKDIR /app

# Install Python dependencies first (cached Docker layer)
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Copy application source code
COPY services/ ./services/

# Expose FastAPI port
EXPOSE 8000

# Run Uvicorn listening on all container interfaces (0.0.0.0)
CMD ["uvicorn", "services.device_gateway.main:app", "--host", "0.0.0.0", "--port", "8000"]
