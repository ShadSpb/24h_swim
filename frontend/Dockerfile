# Build stage
FROM node:22-alpine AS builder

WORKDIR /app

# Copy package files
COPY package*.json ./
RUN npm ci

# Copy source code
COPY . .

# Build the application
RUN npm run build

# Production stage
FROM node:22-alpine

WORKDIR /app

# Install serve + wget for healthcheck
RUN apk add --no-cache wget \
    && npm install -g serve@14.2.8

# Copy built assets from builder stage
COPY --from=builder /app/dist ./dist

# Static files on an unprivileged port need no root
USER node

# Expose port
EXPOSE 8080

# Start serve
CMD ["serve", "-s", "dist", "-l", "8080"]
