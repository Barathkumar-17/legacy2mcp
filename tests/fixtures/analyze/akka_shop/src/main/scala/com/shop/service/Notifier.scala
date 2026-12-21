package com.shop.service

import com.shop.model.OrderRequest
import org.apache.kafka.clients.producer.{KafkaProducer, ProducerRecord}
import play.api.libs.mailer.{Email, MailerClient}
import scala.concurrent.{ExecutionContext, Future}

class Notifier(producer: KafkaProducer[String, String], mailer: MailerClient)(implicit ec: ExecutionContext) {

  def notify(channel: String, request: OrderRequest): Future[Unit] = {
    producer.send(new ProducerRecord[String, String]("order-events", request.id, request.toString))
    Future.successful(())
  }

  def digest(email: String): Future[Unit] = {
    mailer.send(Email("digest", "shop@example.com", Seq(email), body = "daily digest"))
    Future.successful(())
  }
}
