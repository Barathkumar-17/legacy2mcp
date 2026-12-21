name := "akka-shop"

scalaVersion := "2.13.14"

libraryDependencies ++= Seq(
  "com.typesafe.akka" %% "akka-http" % "10.5.3",
  "com.typesafe.akka" %% "akka-stream" % "2.8.6",
  "org.apache.pekko" %% "pekko-http" % "1.0.1",
  "org.tpolecat" %% "doobie-core" % "1.0.0-RC5",
  "io.getquill" %% "quill-jdbc" % "4.8.4",
  "org.apache.kafka" % "kafka-clients" % "3.7.0",
  "com.typesafe.play" %% "play-mailer" % "10.1.0"
)
