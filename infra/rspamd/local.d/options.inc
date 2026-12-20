# Resolver used by Rspamd workers. Keep DNS configuration out of the image.
dns {
  nameserver = ["1.1.1.1", "9.9.9.9"];
}
