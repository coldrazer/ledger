terraform {
  required_version = ">= 1.6"
  required_providers {
    aws    = { source = "hashicorp/aws", version = ">= 5.70, < 7.0" }
    random = { source = "hashicorp/random", version = "~> 3.6" }
  }
  # Keep state remote and encrypted: it holds the generated database passwords. See backend.tf.example.
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { app = var.name, env = var.env, managed_by = "terraform" }
  }
}

data "aws_caller_identity" "me" {}
data "aws_availability_zones" "up" { state = "available" }
