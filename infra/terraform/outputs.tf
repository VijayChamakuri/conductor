output "public_ip" {
  description = "Elastic IP of the node."
  value       = aws_eip.node.public_ip
}

output "site_url" {
  description = "Caddy's HTTPS address."
  value       = "https://${local.site_address}"
}

output "bucket_name" {
  description = "Private S3 bucket for trajectory exports."
  value       = aws_s3_bucket.trajectories.bucket
}

output "ssh_command" {
  description = "SSH to the node (only from ssh_cidr)."
  value       = "ssh ubuntu@${aws_eip.node.public_ip}"
}

output "grafana_tunnel_command" {
  description = "Forward Grafana to http://127.0.0.1:3001 over SSH."
  value       = "ssh -N -L 3001:172.30.0.30:3000 ubuntu@${aws_eip.node.public_ip}"
}
