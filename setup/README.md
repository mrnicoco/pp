# Setting up the podcast on Oracle Cloud

One script does everything. The podcast's files and server fit in what Oracle's
Always Free account includes. When Oracle has no free server left, the server
can be at Akamai Cloud instead, for $5 a month.

## Create the podcast

1. Sign in to [Oracle Cloud](https://cloud.oracle.com), then open **Cloud
   Shell** (the `>_` icon at the top right, then **Cloud Shell**).
2. In the **Network** menu at the top of Cloud Shell, choose **Public
   Network**. Without it, Cloud Shell can't download the project.
3. Download this project and go into its folder:

   ```
   git clone https://github.com/mrnicoco/pp.git
   cd pp
   ```

4. Test the storage first. This creates two storage buckets, tries them, and
   prints a result that you can paste to Claude:

   ```
   setup/oracle.sh --check
   ```

5. Create the rest:

   ```
   setup/oracle.sh
   ```

   Choose a password when it asks. You need it to connect Claude and to open
   the upload page, so keep it in a password manager.

The first time takes 10 to 20 minutes, sometimes up to an hour. At the end, the
script shows three addresses: the feed for Apple Podcasts, your upload page, and
the connector for Claude.

If it stops, read the message and run it again. It continues where it stopped.

**"Oracle has no free server available right now"** is common and not your
fault. Run the script again a few hours later, or let it try every 5 minutes
while Cloud Shell stays open:

```
setup/oracle.sh --keep-trying
```

Or use a server at Akamai Cloud, as described next.

## With the server at Akamai Cloud

Your files stay in Oracle's free storage. Only the server, which you need for
publishing, is at Akamai. It costs $5 a month before tax. Akamai uses your
credit first, then charges your payment method. The
[billing page](https://cloud.linode.com/account/billing) shows your credit and
when it ends.

1. Create a token on [Akamai's token page](https://cloud.linode.com/profile/tokens)
   with **Create a Personal Access Token**:
   - Choose the shortest expiry.
   - Choose **No Access** for everything, then **Read/Write** for **Linodes** and
     **Firewalls**.
2. In Oracle's Cloud Shell, run this in the project's folder:

   ```
   setup/oracle.sh --akamai
   ```

3. Paste the token when the script asks. Never paste it anywhere else. The
   script doesn't save it, and you can delete it on the same page afterwards.

The script remembers this choice, so everything below works in the same way. It
asks for a new token only to rebuild or delete the server.

The server signs in to Oracle as a user named `podcast-publisher`, which can
only use the podcast's two storage buckets.

## Update

Get the new code, then run the script again:

```
git pull
setup/oracle.sh
```

The server installs the new version within about 5 minutes. If that version
doesn't start, the server goes back to the previous one by itself.

Do the same after changing `show.json` (the podcast's title and description) or
`setup/cover.jpg`.

## Choose a new password

```
setup/oracle.sh --new-password
```

This signs everyone out. Reconnect the connector in Claude afterwards.

## If the server stops

Your episodes and feed don't depend on the server: people can keep listening.
You only need the server to publish.

Oracle can take back free servers that are barely used, and this one often sits
idle. Akamai doesn't do that, but stops servers that aren't paid for. If the upload page stops answering, run `setup/oracle.sh`. It starts the
server again, or creates a new one.

If that doesn't help, run this and paste the end of the result to Claude:

```
setup/oracle.sh --server-log
```

## Rebuild the server

```
setup/oracle.sh --rebuild-server
```

This installs the server again from nothing and keeps your episodes and
password. The address normally stays the same. If it changes, the script tells
you, and you add the connector to Claude again.

At Oracle, only do this when needed: if no free server is left at that moment,
you can't publish until one is available.

## Use your own domain name

```
PODCAST_DOMAIN=podcast.example.com setup/oracle.sh
```

The script tells you which `A` record to add at your domain's provider. It
remembers the domain. To go back to the free name, run
`PODCAST_DOMAIN= setup/oracle.sh`.

## Delete everything

```
setup/oracle.sh --delete-everything
```

This deletes the server, all episodes, the feed and the settings. It can't be
undone, and it asks you to confirm first.

## Free limits to know

- **Storage:** 20 GB in total. The app stops at the limit in `show.json` (18 GB).
- **Requests to the storage:** 50,000 a month. The server uses about 9,000 of
  them to look for updates.
- **Servers:** at Oracle, the script only creates one, of a free type. If you create other
  servers in the same account, they share the same free allowance.
